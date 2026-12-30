"""에이전트 메인 루프: 관찰 -> 판단(규칙 엔진) -> 행동 계획 -> 설명.

차단 결정은 규칙 엔진(guardrail)이 내린다. 공시 확인(disclosure_check)은
통과 종목의 최근 신용 이벤트를 읽고 경고 단계(0/1/2)만 매기며, 단계는
위험 예산(risk_budget)의 위험량 배수로만 반영돼 비중이 줄어든다.
LLM_API_KEY가 있으면 LLM이 경고를 상향할 수 있지만, 차단 결정을
뒤집거나 규칙 기반 경고를 완화하지는 못한다.
"""
from __future__ import annotations

import json
import sys

from disclosure_check import (DEFAULT_LLM_WARNINGS_PATH, attach_warnings,
                              check_disclosures)
from guardrail import check
from risk_budget import allocate


def explain(decision: dict) -> str:
    """차단/통과 이유 + 공시 경고 이유를 한 문장으로."""
    parts = [decision.get("reason", "")]
    if decision.get("disclosure_reason"):
        parts.append(decision["disclosure_reason"])
    return " / ".join(p for p in parts if p)


def run(candidates: list[str], warnings: dict | None = None) -> dict:
    """warnings를 주입하면 공시 조회 없이 테스트할 수 있다."""
    result = check(candidates)
    passed = result["pass"]
    if warnings is None:
        try:
            warnings = check_disclosures(
                [p["stock_code"] for p in passed],
                items={p["stock_code"]: p for p in passed},
                llm_warnings_path=DEFAULT_LLM_WARNINGS_PATH)
        except Exception as e:  # 공시 조회 실패가 판단을 막으면 안 된다
            print(f"경고: 공시 확인 실패, 경고 0으로 진행: {e}", file=sys.stderr)
            warnings = {}
    orders = []
    for item in allocate(attach_warnings(passed, warnings)):
        orders.append({
            "stock_code": item["stock_code"],
            "corp_name": item.get("corp_name"),
            "action": "BUY_PLAN",
            "dry_run": True,
            "weight_pct": item["weight_pct"],
            "risk_units": item["risk_units"],
            "budget_used": item["budget_used"],
            "llm_warning": item["llm_warning"],
            "disclosure_reason": item.get("disclosure_reason", ""),
            "disclosure_events": item.get("disclosure_events", []),
            "explanation": explain(item),
        })
    for item in result["block"]:
        item["explanation"] = explain(item)
    return {"orders": orders, "blocked": result["block"]}


if __name__ == "__main__":
    codes = sys.argv[1:] or ["005930", "341170"]
    print(json.dumps(run(codes), ensure_ascii=False, indent=2))
