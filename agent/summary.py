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
import glob
import json
import os
from collections import Counter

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


def load_logs(log_dir: str = LOG_DIR) -> list[dict]:
    records = []
    paths = sorted(glob.glob(os.path.join(log_dir, "decisions-*.jsonl"))
                   + glob.glob(os.path.join(log_dir, "intraday-*.jsonl")))
    for path in paths:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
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
    records = dedupe_records(records)
    dates = sorted({r["date"] for r in records})
    decisions = [r for r in records
                 if r.get("record_type") in (None, "decision")]
    sells = [r for r in records if r.get("record_type") == "sell"]
    executions = [r for r in records
                  if r.get("record_type") == "execution"]
    shadow_latest: dict[str, dict] = {}
    for r in records:
        if r.get("record_type") != "shadow" or not r.get("profile"):
            continue
        prev = shadow_latest.get(r["profile"])
        if prev is None or str(r.get("date") or "") >= str(prev.get("date") or ""):
            shadow_latest[r["profile"]] = r
    shadow_profiles = {
        name: {
            "profile_label": r.get("profile_label"),
            "last_date": r.get("date"),
            "status": r.get("status"),
            "equity_krw": r.get("equity_krw"),
            "return_pct": r.get("return_pct"),
            "daily_return_pct": r.get("daily_return_pct"),
            "invested_pct": r.get("invested_pct"),
            "invested_krw": r.get("invested_krw"),
            "cash_krw": r.get("cash_krw"),
            "cash_pct": r.get("cash_pct"),
            "total_budget": (r.get("config") or {}).get("total_budget"),
            "position_count": r.get("position_count"),
            "max_drawdown_pct": r.get("max_drawdown_pct"),
            "shadow_version": r.get("shadow_version"),
            "shadow_start_date": r.get("shadow_start_date"),
            "buy_krw": r.get("buy_krw"),
            "sell_krw": r.get("sell_krw"),
            "cumulative_buy_krw": r.get("cumulative_buy_krw"),
            "cumulative_sell_krw": r.get("cumulative_sell_krw"),
        }
        for name, r in shadow_latest.items()
    }
    blocked = [r for r in decisions if r.get("blocked")]
    ordered = [r for r in decisions + executions if r.get("ordered")]
    deferred = [r for r in decisions if r.get("order_status") == "deferred"
                or (r.get("short_term") or {}).get("decision") == "DEFER"]
    excluded_st = [r for r in decisions
                   if r.get("order_status") == "excluded_short_term"
                   or (r.get("short_term") or {}).get("decision") == "EXCLUDE"]
    blocked_counter = Counter(
        (r["stock_code"], r.get("corp_name") or "") for r in blocked)
    sold_counter = Counter(
        (r["stock_code"], r.get("corp_name") or "")
        for r in sells if r.get("sold"))
    queue_records = [r for r in records
                     if r.get("record_type") == "candidate_queue"]
    ml_decisions = [r for r in decisions if r.get("ml_brake")]
    ml_brake_summary = {
        "decision_count": len(ml_decisions),
        "selected_count": len([r for r in ml_decisions
                               if r.get("candidate_source") in (
                                   "liquidity_core", "hidden_gem")]),
        "warning_uplift_count": len([
            r for r in ml_decisions
            if (r.get("ml_warning_uplift") or 0) > 0]),
        "queue_count": len([r for r in queue_records
                            if r.get("ml_brake")]),
        "queue_demoted_count": len([
            r for r in queue_records if r.get("ml_queue_demoted")]),
        "score_missing_count": len([
            r for r in decisions
            if r.get("ml_score_status") == "missing"]),
        "score_error_count": len([
            r for r in records if r.get("ml_score_error")]),
    }
    # ML 그림자 쌍 차이: 같은 조건에서 브레이크만 다르므로
    # 평가액/수익률/낙폭 차이가 브레이크 효과 측정값이다.
    ml_pair = None
    brake_p = shadow_profiles.get("ml_brake")
    no_brake_p = shadow_profiles.get("ml_no_brake")
    if brake_p and no_brake_p:
        def _diff(key):
            a, b = brake_p.get(key), no_brake_p.get(key)
            return round(a - b, 2) if isinstance(a, (int, float)) \
                and isinstance(b, (int, float)) else None
        ml_pair = {
            "last_date": brake_p.get("last_date"),
            "equity_diff_krw": _diff("equity_krw"),
            "return_diff_pct": _diff("return_pct"),
            "max_drawdown_diff_pct": _diff("max_drawdown_pct"),
            "invested_diff_pct": _diff("invested_pct"),
        }
    # 게이트 그림자 실험 집계: 조합별 가상 판정 수와 실주문
    # 조합(-5%/+7%)과 달라진 횟수. 수익률 비교는 재생 분석
    # (gate_shadow_analysis.py)이 맡고, 여기서는 기록이 쌓이는지
    # 와 조합이 실제로 갈리는지(live와 다른 판정 수)만 본다.
    gate_combos: dict[str, dict] = {}
    gate_observations = 0
    for r in executions:
        shadow = r.get("gate_shadow") or {}
        combos = shadow.get("combos") or []
        if not combos or not gate_shadow_eligible(r):
            continue
        # 한 주를 살 수 없는 관측(planned<현재가)은 요약 관측
        # 수에서 뺀다. 재생 분석은 조합별 종결을 위해 기록을
        # 보지만, 모니터링 숫자는 살 수 있는 관측 기준이다.
        try:
            price = int(r.get("current_price"))
        except (TypeError, ValueError, OverflowError):
            continue
        if price <= 0 or price > r["planned_amount_krw"]:
            continue
        gate_observations += 1
        live_action = next((c["action"] for c in combos
                            if c.get("is_live")), None)
        for c in combos:
            key = f"{c['down_pct']:+g}/{c['up_pct']:+g}"
            agg = gate_combos.setdefault(key, {
                "down_pct": c["down_pct"], "up_pct": c["up_pct"],
                "is_live": bool(c.get("is_live")),
                "execute": 0, "wait": 0, "skip": 0, "gated": 0,
                "differs_from_live": 0})
            agg[c["action"].lower()] = agg.get(c["action"].lower(), 0) + 1
            if c.get("gated"):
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
        "duplicate_records_removed": raw_count - len(records),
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
                                if r.get("ordered")]),
        "deferred_count": len(deferred),
        "excluded_short_term_count": len(excluded_st),
        "sell_check_count": len(sells),
        "sell_planned_count": len([r for r in sells
                                   if (r.get("sell_qty") or 0) > 0]),
        "sell_count": len([r for r in sells if r.get("sold")]),
        "sold_stocks": [
            {"stock_code": code, "corp_name": name, "times_sold": n}
            for (code, name), n in sold_counter.most_common()
        ],
        "shadow_profiles": shadow_profiles,
        "gate_shadow": gate_shadow_summary,
        "ml_brake": ml_brake_summary,
        "ml_shadow_pair": ml_pair,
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


def _pick(source, keys) -> dict:
    source = source if isinstance(source, dict) else {}
    return {k: source.get(k) for k in keys}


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
    out["gate_shadow"] = {
        "observations": gate.get("observations"),
        "combos": [_pick(c, _PUBLIC_GATE_COMBO_KEYS)
                   for c in gate.get("combos") or []
                   if isinstance(c, dict)],
    }
    out["ml_brake"] = _pick(summary.get("ml_brake"),
                            _PUBLIC_ML_BRAKE_KEYS)
    pair = summary.get("ml_shadow_pair")
    out["ml_shadow_pair"] = _pick(pair, _PUBLIC_ML_PAIR_KEYS) \
        if isinstance(pair, dict) else None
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
    for name in ("bold", "cautious", "ml_brake", "ml_no_brake"):
        p = (s.get("shadow_profiles") or {}).get(name)
        if p:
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
    gate = s.get("gate_shadow") or {}
    if gate.get("observations"):
        live = next((c for c in gate["combos"] if c["is_live"]), None)
        differs = max((c["differs_from_live"] for c in gate["combos"]),
                      default=0)
        lines.append(
            f"게이트 그림자: 관측 {gate['observations']}건, "
            f"실주문 조합({live['down_pct']:+g}%/{live['up_pct']:+g}%) "
            f"게이트 {live['gated']}건, 조합 간 최대 판정 차이 {differs}건 "
            "(기록 전용, 주문 무관)")
    pair = s.get("ml_shadow_pair")
    if pair:
        lines.append(
            f"ML 그림자 쌍 차이(브레이크-무브레이크): "
            f"평가액 {pair['equity_diff_krw']:,}원, "
            f"누적 {pair['return_diff_pct']:+.2f}%p")
    lines.append("차단 종목:")
    if s["blocked_stocks"]:
        for b in s["blocked_stocks"]:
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
