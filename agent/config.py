"""자리 기준 상수의 단일 출처.

최대 보유 20종목은 2026-12-30 클로드 상담으로 재시작 전에 고정한
값이다. 30종목은 보유가 28종목이던 때 신규 매수가 막히지 않도록
정한 임시값이었고, 계정 초기화 뒤에는 그 근거가 사라졌다. 하루
신규 2종목·확인형 분할·약 20일 운영을 가정하면 20종목은 11일째
자리가 차고 평균 투자 비중이 30종목보다 높으며, 한 종목 -50%
하락의 계좌 영향은 -2.5%로 제한된다. 15종목은 9일째부터 신규
진입이 거의 없어 깔때기 작동 기록이 절반 기간에 그친다.

아래 값은 모두 이 자리 기준에서 파생한다. 다른 모듈은 숫자를
다시 적지 않고 여기서 가져온다.
"""
from __future__ import annotations

CAPITAL_KRW = 10_000_000
MAX_HOLDINGS = 20
SEAT_PCT = 100.0 / MAX_HOLDINGS              # 종목당 5%
SEAT_AMOUNT_KRW = CAPITAL_KRW // MAX_HOLDINGS  # 종목당 500,000원

# 확인형 분할(첫날 절반, 다음 날 나머지)에서 1차로 최소 1주를
# 살 수 있어야 하므로 가격 상한은 자리 금액의 절반이다.
MAX_PRICE_KRW = SEAT_AMOUNT_KRW // 2          # 250,000원
# 단기 층 주문 상한은 20일 평균 거래대금의 0.1%다. 자리 금액
# 전액을 그 상한 안에서 사려면 평균 거래대금이 5억원 이상이어야 한다.
MIN_AVG_TRADING_VALUE_20D_KRW = SEAT_AMOUNT_KRW * 1000

# 그림자 포트폴리오 상한도 본체 자리 기준의 배수로 맞춘다.
# 대담한 놈은 위험 예산 2배에 맞춰 상한도 2배, 소극적인 놈은
# 위험 예산 절반에 맞춰 상한도 절반이다. 종목당 위험량 상한은
# 본체와 같은 원칙으로 비중 상한과 같은 값을 쓴다.
SHADOW_BOLD_CAP_PCT = SEAT_PCT * 2.0          # 10%
SHADOW_BOLD_RISK_CAP = SHADOW_BOLD_CAP_PCT
SHADOW_CAUTIOUS_CAP_PCT = SEAT_PCT * 0.5      # 2.5%
SHADOW_CAUTIOUS_RISK_CAP = SHADOW_CAUTIOUS_CAP_PCT
