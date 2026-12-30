"""주문 접수와 체결을 분리하는 원장 필드.

키움 주문 API의 return_code=0은 주문이 접수됐다는 뜻이지 체결됐다는
뜻이 아니다. 시장가 주문도 부분 체결·미체결이 가능하므로, 접수
응답만으로 filled 수량이나 체결가를 지어내지 않는다. 체결 확인
조회가 붙기 전까지 fill_status는 unconfirmed로 남고, 중복 주문
방지는 접수 사실(order_accepted/ordered/sold)을 기준으로 한다.
"""
from __future__ import annotations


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
    }


def acceptance_fields(resp: dict, side: str) -> dict:
    accepted = str((resp or {}).get("return_code")) == "0"
    return {
        "order_side": side,
        "order_submitted": True,
        "order_accepted": accepted,
        # 접수 응답에는 체결 수량/가격이 없다. 확인 전까지 모른다.
        "fill_status": "unconfirmed" if accepted else "rejected",
        "filled_qty": None,
        "fill_price_krw": None,
        "fill_confirmed_at": None,
        "ledger_stage": "accepted_unconfirmed" if accepted else "rejected",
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
    }
